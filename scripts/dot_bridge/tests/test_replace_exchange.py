# SPDX-License-Identifier: 0BSD
"""Kill the actual guest processes on either side of both successful renameat2 calls."""

import base64
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest

from dot_bridge import replace_files as files

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux guest process deaths")
PACKAGE = Path(files.__file__).parent
IDENT = "a" * 24
# Only signal the process that started this script, or its installer child. Never signal the test runner.
CUT = """
if sys.argv[1:2] == ["install"]:
    import signal
    keeper = os.getpid()
    Path("keeper").write_text(str(keeper))
    real_publish = publish
    def publish(tree, target, exchange=False):
        first = target.read_text() == "old"
        if first and not Path("cut").exists():
            saved = target.with_name("edit")
            saved.write_text("independent save")
            saved.replace(target)
        def cut(where):
            if Path("cut").exists() or os.environ["CUT"] != ("forward-" if first else "undo-") + where:
                return
            Path("cut").write_text(str(os.getpid()))
            victim = os.environ["VICTIM"]
            if victim in ("keeper", "both") and keeper != os.getpid():
                os.kill(keeper, signal.SIGKILL)
            if victim != "keeper":
                os.kill(os.getpid(), signal.SIGKILL)
        cut("before")
        real_publish(tree, target, exchange)
        cut("after")
"""


def restore_original(target):
    target.write_text("old")
    os.utime(target, ns=(1700000000000000000, 1700000000000000000))


def guest(tmp_path, victim, cut):
    env = {**os.environ, "HOME": str(tmp_path), "VICTIM": victim, "CUT": cut}
    env.pop("SUDO_UID", None)
    root = tmp_path / "workspace"
    root.mkdir()
    (root / ".dot-bridge-lease").write_text("disk")
    src, target = tmp_path / "source", root / "work"
    src.write_text("incoming")
    restore_original(target)
    before, expected = files.digest(target), files.digest(src)
    batch = tmp_path / ".cache/dot-bridge" / ("replace-" + IDENT)
    batch.mkdir(mode=0o700, parents=True)
    files.pack(src, batch / (expected + ".tar"), expected)
    program = Path(files.__file__).read_text().replace('Path("/workspace")', 'Path("workspace").absolute()')
    program = program.replace('if __name__ == "__main__":', CUT + '\nif __name__ == "__main__":')

    def run(*args):
        return subprocess.run(args, cwd=tmp_path, env=env, capture_output=True, timeout=15)

    def command(verb, *args):
        return run(sys.executable, "-IB", "-c", program, verb, IDENT, "workspace", "disk", *args)

    result = command("install", "work", expected, before)
    assert (tmp_path / "cut").exists(), result.stderr
    assert result.returncode != 0
    return target, run, command


@pytest.mark.parametrize("cut", ["forward-before", "forward-after", "undo-before", "undo-after"])
@pytest.mark.parametrize("victim", ["installer", "keeper", "both"])
def test_death_at_each_exchange(tmp_path, victim, cut):
    target, _, command = guest(tmp_path, victim, cut)
    if victim == "both":
        result = command("inventory", "work")
        assert json.loads(result.stdout)["work"] == files.digest(target)
    assert target.read_text() == "independent save"
    assert (tmp_path / "cut").read_text() != (tmp_path / "keeper").read_text()
    assert next(target.parent.glob("dot-bridge-incoming-*/tree")).read_text() == "incoming"
    assert command("inventory", "work").returncode == 0
    assert target.read_text() == "independent save"


@pytest.mark.parametrize("startup", ["plain", "guest", "job", "keeper"])
def test_first_login_or_job_after_both_die(tmp_path, startup):
    target, run, _ = guest(tmp_path, "both", "forward-after")
    assert target.read_text() == "incoming"
    if startup in ("job", "keeper"):
        spec = dict(name="read", argv=["sh", "-c", "cat workspace/work > seen"], dir=str(tmp_path))
        program = (PACKAGE / "job_remote.py").read_text()
        if startup == "keeper":
            # Arrange the cut between the initial command check and the keeper's start.
            program = program.replace(
                '        recover_exchange()\n        if verb == "follow":', '        if verb == "follow":'
            )
        result = run(sys.executable, "-IB", "-c", program, "start", base64.b64encode(json.dumps(spec).encode()))
        assert json.loads(result.stdout).get("state") in ("running", "ended")
    else:
        if startup == "plain":
            guide = (PACKAGE.parents[1] / "compute-replace.md").read_text(encoding="utf-8")
            hook = next(line for line in guide.splitlines() if line.endswith('recover.py" recover'))
        else:
            from dot_bridge.guest_kit import trust

            hook = trust.EXCHANGE.decode()
        result = run("bash", "-c", hook + "\ncat workspace/work > seen")
        assert result.returncode == 0 and not result.stdout
    assert target.read_text() == "independent save"
    for _ in range(200):
        if (tmp_path / "seen").exists() and (tmp_path / "seen").read_text() == "independent save":
            return
        time.sleep(0.01)
    pytest.fail("The first command did not see the restored save")


def test_first_service_command_after_both_die(tmp_path):
    from types import SimpleNamespace
    from dot_bridge.compute_fleet_look import on_machine

    target, run, _ = guest(tmp_path, "both", "forward-after")

    def execute(_, argv, **options):
        return run(*argv)

    manager = SimpleNamespace(service=SimpleNamespace(execute=execute))
    row = {"compute": {"replacement_id": IDENT}, "environment_id": "test"}
    answer = on_machine(manager, row, ["cat", str(target)], 30)
    assert answer.stdout == b"independent save"


def test_durable_intent_binds_both_names_before_the_call(tmp_path):
    target, _, _ = guest(tmp_path, "both", "forward-before")
    pending = tmp_path / ".local/state/dot-bridge-cloud-worker/exchange/pending.json"
    record = json.loads(pending.read_text())
    tree = target.parent / record["folder"] / "tree"
    assert record["name"] == target.name and record["incoming"] == list(files.stamp(tree)[:2])
    assert record["original"] != list(files.stamp(target)[:2])  # save by rename
    assert record["expected"] == files.digest(tree)
    assert record["previous"] != files.digest(target)


def test_replay_keeps_later_writes_on_both_inodes(tmp_path):
    target, _, command = guest(tmp_path, "both", "forward-after")
    # A writer saves into the incoming inode while the installer and keeper are gone.
    digest = files.digest(target)
    target.write_text("another save")
    assert command("inventory", "work").returncode == 0
    assert target.read_text() == "independent save"
    restore_original(target)
    result = command("release", "work", digest)
    assert result.returncode == files.DISPLACED_CHANGED
    assert Path(json.loads(result.stdout)).read_text() == "another save"


def test_clean_supervised_exchange(tmp_path):
    target, _, command = guest(tmp_path, "both", "forward-before")
    assert command("inventory", "work").returncode == 0
    restore_original(target)
    source = tmp_path / "source"
    result = command("install", "work", files.digest(source), files.digest(target))
    assert result.returncode == 0 and target.read_text() == "incoming"
    assert not list(target.parent.glob("dot-bridge-incoming-*"))


def test_concurrent_replay_never_exchanges_twice(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    target, _, command = guest(tmp_path, "both", "forward-after")
    with ThreadPoolExecutor(3) as pool:
        results = list(pool.map(lambda _: command("inventory", "work"), range(3)))
    assert all(r.returncode == 0 and json.loads(r.stdout)["work"] == files.digest(target) for r in results)
    assert target.read_text() == "independent save"


def test_recovery_refuses_substituted_folder(tmp_path):
    target, _, command = guest(tmp_path, "both", "forward-after")
    tree = next(target.parent.glob("dot-bridge-incoming-*/tree"))
    tree.parent.rename(tmp_path / "saved")
    tree.parent.mkdir()
    tree.write_text("unrelated")
    result = command("inventory", "work")
    assert result.returncode != 0 and not result.stdout
    assert tree.read_text() == "unrelated" and target.read_text() == "incoming"
    assert (tmp_path / "saved/tree").read_text() == "independent save"


def test_sync_failure_prevents_publication(tmp_path, monkeypatch):
    src, target, archive = (tmp_path / n for n in ("source", "work", "archive.tar"))
    src.write_text("incoming")
    restore_original(target)
    expected = files.digest(src)
    files.pack(src, archive, expected)

    def fail(fd):
        raise OSError("sync refused")

    monkeypatch.setattr(files.os, "fsync", fail)
    monkeypatch.setattr(files, "publish", lambda *args: pytest.fail("published with an unsynced intent"))
    with pytest.raises(OSError, match="sync refused"):
        files.install(target, archive, expected, files.digest(target), intent=tmp_path / "pending.json")
    assert target.read_text() == "old"


def test_guest_installs_login_and_command_checks_only_once(tmp_path, monkeypatch):
    from dot_bridge.guest_kit import trust

    shell = tmp_path / "etc/bash.bashrc"
    shell.parent.mkdir()
    shell.write_bytes(b"return\n")

    def install(path, data):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    monkeypatch.setattr(trust, "Path", lambda path: tmp_path / path.lstrip("/"))
    monkeypatch.setattr(trust, "install", install)
    trust.exchange_hook()
    trust.exchange_hook()
    assert shell.read_bytes() == trust.EXCHANGE + b"return\n"
    assert (tmp_path / "etc/profile.d/01-dot-bridge-exchange.sh").read_bytes() == trust.EXCHANGE
