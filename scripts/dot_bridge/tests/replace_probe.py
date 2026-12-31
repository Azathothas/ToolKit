# SPDX-License-Identifier: 0BSD
"""Guest side of the two live drills. Only the interrupted exchange needs a public workspace entry."""

import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

root = Path(__file__).resolve().parent
sys.path.insert(0, str(root))
import replace_files as files
from replace_repos import git_receipt

archive = root / "received.tar"
target = root.with_name(root.name + "-work")
repos = root / "repos"
ORIGINAL_TIME = (1700000000000000000, 1700000000000000000)


def seed():
    (root / "tools").mkdir()
    with (root / "tools/data").open("xb") as stream:
        stream.truncate(386_000_000)
    for i in range(7):
        repo = repos / str(i)
        repo.mkdir(parents=True)

        def git(*args):
            subprocess.run(
                ["git", "-c", "core.hooksPath=/dev/null", "-c", "user.name=Fixture", "-c", "user.email=fixture", *args],
                cwd=repo,
                check=True,
            )

        git("init", "-q")
        tracked = repo / "tracked"
        tracked.write_text("original")
        git("add", "tracked")
        git("commit", "-qm", "Seed")
        if i in (2, 6):
            tracked.write_text("staged")
            git("add", "tracked")
            tracked.write_text("unstaged")
            (repo / "untracked").write_text("untracked")


def interrupt(digest, victim):
    state = files.exchange_state()
    # A real login reads this directory. Never reuse another operation's state.
    state.mkdir(mode=0o700, parents=True)
    with target.open("x") as stream:
        stream.write("old")
    os.utime(target, ns=ORIGINAL_TIME)
    result = subprocess.run(
        [sys.executable, "-IB", __file__, "child", digest, victim.split("-")[0]], capture_output=True, timeout=60
    )
    if not result.returncode or not (root / "cut").is_file():
        raise RuntimeError("missed exchange")
    if target.read_text() != ("incoming" if victim.startswith("both") else "saved"):
        raise RuntimeError("unexpected public bytes")
    if victim == "both-command":
        subprocess.run([sys.executable, "-IB", files.__file__, "recover"], check=True, timeout=30)
        if target.read_text() != "saved":
            raise RuntimeError("command missed the save")
    if victim == "both-job":
        import job_remote

        # Go straight to start so only the keeper gets a chance to repair the name.
        jobs = root / "jobs"
        jobs.mkdir()
        job_remote.folder = lambda: jobs
        job_remote.start(dict(name="read", dir=str(root), argv=["sh", "-c", 'cat "$1" > seen', "_", str(target)]))
        for _ in range(200):
            if (jobs / "read/end.json").read_bytes().strip():
                break
            time.sleep(0.05)
        else:
            raise TimeoutError("keeper did not finish")
        if (root / "seen").read_text() != "saved":
            raise RuntimeError("keeper missed the save")


def child(digest, victim):
    keeper = os.getpid()
    publish = files.publish

    def save(tree, dest, exchange):
        if (root / "cut").exists():
            return publish(tree, dest, exchange)
        if os.getpid() == keeper or os.getppid() != keeper or dest != target:
            raise RuntimeError("no supervised child")
        dest.write_text("saved")
        publish(tree, dest, exchange)
        (root / "cut").touch(exist_ok=False)
        if victim in ("keeper", "both"):
            os.kill(keeper, signal.SIGKILL)
        if victim in ("installer", "both"):
            os.kill(os.getpid(), signal.SIGKILL)

    files.publish = save
    files.supervised_install(target, archive, digest, files.digest(target))


def verify(digest):
    state = files.exchange_state()
    if (state / "pending.json").exists() or target.read_text() != "saved":
        raise RuntimeError("recovery incomplete")
    helper = state / "recover.py"
    if helper.read_text() != Path(files.__file__).read_text():
        raise RuntimeError("helper changed")
    target.write_text("old")
    os.utime(target, ns=ORIGINAL_TIME)
    files.clear_incoming(target, archive)
    target.unlink()
    helper.unlink()
    state.rmdir()
    (root / "cut").unlink()


def main(action, *args):
    if action == "seed":
        seed()
    elif action == "seed-save":
        (root / "input").write_text("incoming")
    elif action == "pack":
        path = root / args[0]
        digest = files.digest(path)
        files.pack(path, path.with_suffix(".tar"), digest)
        print(digest)
    elif action == "install":
        name, digest = args
        files.install(root / name, archive, digest)
        if files.digest(root / name) != digest:
            raise RuntimeError("copy changed")
        archive.unlink()
    elif action == "trial":
        with (root / "tools/data").open("rb") as data:
            if int(subprocess.check_output(["wc", "-c"], stdin=data)) != 386_000_000:
                raise RuntimeError("trial failed")
    elif action == "refs":
        refs = git_receipt(repos)
        if len(refs) != 7:
            raise RuntimeError("incomplete repositories")
        print(json.dumps(refs, sort_keys=True))
    else:
        {"interrupt": interrupt, "child": child, "verify": verify}[action](*args)


if __name__ == "__main__":
    main(*sys.argv[1:])
