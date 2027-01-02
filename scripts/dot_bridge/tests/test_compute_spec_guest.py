# SPDX-License-Identifier: 0BSD
import base64
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux guest runner")


def start(tmp, spec, *, dry=False, mask=0o022, files=()):
    from dot_bridge import compute_spec_guest as guest

    src = Path(guest.__file__).read_text()
    script = tmp / "runner.py"
    script.write_text(
        src
        + "\nraise SystemExit(main("
        + repr(dict(spec=spec, files=files))
        + ", workspace="
        + repr(str(tmp))
        + ", dry="
        + repr(dry)
        + "))"
    )
    return subprocess.Popen(
        [sys.executable, script],
        cwd=tmp,
        env=dict(os.environ, HOME=str(tmp)),
        stdout=subprocess.PIPE,
        text=True,
        umask=mask,
    )


@pytest.mark.parametrize("mask", [0o022, 0o077])
def test_run_twice(tmp_path, mask):
    from dot_bridge import compute_spec_guest

    assert compute_spec_guest
    target = tmp_path / "personal"
    target.write_text("old")
    spec = dict(
        file=[{"to": str(target), "mode": "0640"}],
        git={"name": "Example"},
        step=[dict(name="first", run="echo called >> calls", proof="test -f calls")],
    )
    files = [base64.b64encode(b"new").decode()]

    def run(dry=False):
        proc = start(tmp_path, spec, files=files, mask=mask, dry=dry)
        out = proc.communicate(timeout=10)[0]
        assert proc.returncode == 0, out
        return [json.loads(line)["state"] for line in out.splitlines()]

    assert "skipped" in run(True)
    assert target.read_text() == "old"
    assert "done" in run()
    assert set(run()) == {"right"}
    assert (tmp_path / "calls").read_text() == "called\n"
    assert target.with_suffix(".before-dot-bridge").read_text() == "old"
    assert target.stat().st_mode & 0o777 == 0o640


def test_interrupted_step_retains_lock(tmp_path):
    spec = dict(step=[dict(name="slow", run="touch started; sleep 1; touch ended", proof="test -f ended")])
    proc = start(tmp_path, spec)
    for _ in range(200):
        if (tmp_path / "started").exists():
            break
        time.sleep(0.01)
    assert (tmp_path / "started").exists()
    proc.kill()
    proc.wait()
    other = start(tmp_path, spec)
    out = other.communicate(timeout=5)[0]
    assert other.returncode == 1 and "running" in out
    time.sleep(1.1)
    last = start(tmp_path, spec)
    assert '"right"' in last.communicate(timeout=5)[0]
    assert last.returncode == 0


def test_ff_only_and_pinned_ref(tmp_path):
    remote = tmp_path / "origin"

    def git(cwd, *args):
        return subprocess.check_output(
            ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", *args], cwd=cwd, text=True
        ).strip()

    git(tmp_path, "init", "-b", "main", str(remote))
    git(remote, "commit", "--allow-empty", "-m", "first")
    one = git(remote, "rev-parse", "HEAD")
    git(remote, "tag", "stable")
    checkout = tmp_path / "work"

    def sync(path, ref, url=remote):
        proc = start(tmp_path, {"repo": [{"url": str(url), "path": str(path), "ref": ref}]})
        return proc.communicate(timeout=10)[0], proc.returncode

    assert sync(checkout, "main")[1] == 0
    git(remote, "commit", "--allow-empty", "-m", "second")
    two = git(remote, "rev-parse", "HEAD")
    assert sync(checkout, "main")[1] == 0 and git(checkout, "rev-parse", "HEAD") == two
    git(checkout, "commit", "--allow-empty", "-m", "local")
    output, code = sync(checkout, "main")
    assert code == 0 and "Fast-forward is unavailable" in output
    assert json.loads(output.splitlines()[0])["state"] == "skipped"
    assert "another remote" in sync(checkout, "main", tmp_path / "other")[0]
    for ref in (one, "stable"):
        target = tmp_path / ref
        assert sync(target, ref)[1] == 0
        assert git(target, "rev-parse", "HEAD") == one


@pytest.mark.parametrize("link", [False, True])
def test_second_local_edit_survives(tmp_path, link):
    target = tmp_path / "config"
    for edit in ("first", "second"):
        target.unlink(missing_ok=True)
        if link:
            target.symlink_to(edit)
        else:
            target.write_text(edit)
        p = start(tmp_path, {"file": [{"to": "config"}]}, files=["bmV3"])
        p.communicate(timeout=5)
        assert p.returncode == 0
    backups = sorted(tmp_path.glob("config.before-dot-bridge*"))
    assert [os.readlink(p) if link else p.read_text() for p in backups] == ["first", "second"]


def test_background_service_releases_lock(tmp_path):
    spec = dict(step=[dict(name="start", run="sleep 30 </dev/null >/dev/null 2>&1 & echo $! > pid")])
    try:
        first = start(tmp_path, spec)
        first.communicate(timeout=5)
        assert first.returncode == 0
        again = start(tmp_path, spec)
        output = again.communicate(timeout=5)[0]
        assert again.returncode == 0, output
    finally:
        if (tmp_path / "pid").exists():
            os.kill(int((tmp_path / "pid").read_text()), 15)


def test_file_inside_new_checkout(tmp_path):
    repo = tmp_path / "origin"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "--allow-empty",
            "-qm",
            "initial",
        ],
        check=True,
    )
    spec = {"repo": [{"url": str(repo), "path": "checkout"}], "file": [{"to": "checkout/config"}]}
    p = start(tmp_path, spec, files=["eA=="])
    output = p.communicate(timeout=10)[0]
    assert p.returncode == 0, output
    assert (tmp_path / "checkout/.git").is_dir()
    assert (tmp_path / "checkout/config").read_bytes() == b"x"
    spec["step"] = [{"name": "later", "run": "touch later"}]
    again = start(tmp_path, spec, files=["eA=="])
    output = again.communicate(timeout=10)[0]
    assert again.returncode == 0 and "Dirty checkout" in output
    assert (tmp_path / "later").exists()


def test_only_the_file_limits_a_command(tmp_path, monkeypatch):
    from dot_bridge import compute_spec_guest as guest

    started, launch = [], subprocess.Popen
    monkeypatch.setattr(guest.subprocess, "Popen", lambda argv, **kw: started.append(argv) or launch(argv, **kw))
    with (tmp_path / "lock").open("a") as lock:
        runner = guest.Runner({"spec": {}, "files": []}, tmp_path, lock, False, subprocess.DEVNULL)
        assert runner.command("sh", "-c", "exit 124", check=False) == 124
        assert "timeout" not in started[0]
        # The process around the command holds the lock. The command itself has neither the lock nor any input.
        assert (
            runner.command("sh", "-c", "cat; test ! -e /proc/self/fd/3; readlink /proc/$PPID/fd/3", capture=True)
            == lock.name
        )
        with pytest.raises(guest.PartError, match="seconds"):
            runner.command("sleep", "0.3", check=False, timeout=0.05)


def test_deploy_crlf_inputs(tmp_path):
    from dot_bridge.compute_spec import load

    script = tmp_path / "input"
    script.write_bytes(b"#!/bin/sh\r\nprintf ok\r\n")
    data = tmp_path / "data"
    data.write_bytes(b"x\r\n\0")
    path = tmp_path / "m.toml"
    path.write_bytes(
        b"version=1\r\n[[file]]\r\nfrom='input'\r\nto='run'\r\nmode='0755'\r\n[[file]]\r\nfrom='data'\r\nto='copy'\r\n"
    )
    saved = load(tmp_path, path)
    p = start(tmp_path, saved["spec"], files=saved["files"])
    p.communicate(timeout=5)
    assert p.returncode == 0
    assert (tmp_path / "copy").read_bytes() == data.read_bytes()
    assert subprocess.check_output([tmp_path / "run"]) == b"ok"


def test_editor_rename_at_publication(tmp_path, monkeypatch):
    from dot_bridge import compute_spec_guest as guest

    path = tmp_path / "config"
    path.write_text("old")
    edit = tmp_path / "editor-save"
    edit.write_text("concurrent edit")
    link = os.link

    def save_after_backup(src, dst, **kw):
        link(src, dst, **kw)
        if Path(dst).name == "config.before-dot-bridge":
            os.replace(edit, path)

    monkeypatch.setattr(os, "link", save_after_backup)
    with (tmp_path / "lock").open("a") as lock:
        runner = guest.Runner({"spec": {}, "files": []}, tmp_path, lock, False, subprocess.DEVNULL)
        assert runner.file({"to": "config"}, "bmV3") == "done"
    assert path.read_text() == "new"
    assert any(p.read_text() == "concurrent edit" for p in tmp_path.glob("config.before-dot-bridge*"))


def test_dry_run_does_not_execute_shell_proof(tmp_path):
    spec = {"step": [{"name": "check", "run": "true", "proof": "touch proof-ran"}]}
    proc = start(tmp_path, spec, dry=True)
    out = proc.communicate(timeout=5)[0]
    assert proc.returncode == 0
    assert not (tmp_path / "proof-ran").exists()
    assert json.loads(out.splitlines()[0])["state"] == "skipped"


def test_large_log_line_is_omitted(capfd):
    from dot_bridge import compute_spec_guest as guest

    with guest.job_output(lambda s: s) as writer:
        os.write(writer, b"x" * 90000 + b"\nnext\n")
    output = capfd.readouterr().out
    assert "x" * 100 not in output
    assert "omitted" in output and "| next" in output


def test_fast_forward_preserves_ignored_local_file(tmp_path):
    origin = tmp_path / "origin"

    def git(*args):
        subprocess.run(
            ["git", "-C", str(origin), "-c", "user.name=Test", "-c", "user.email=test@example.invalid", *args],
            check=True,
            capture_output=True,
        )

    origin.mkdir()
    git("init", "-b", "main")
    (origin / ".gitignore").write_text("artifact\n")
    git("add", ".gitignore")
    git("commit", "-m", "initial")
    spec = {"repo": [{"url": str(origin), "path": "checkout"}]}
    first = start(tmp_path, spec)
    first.communicate(timeout=10)
    assert first.returncode == 0
    local = tmp_path / "checkout/artifact"
    local.write_text("local work")
    (origin / "artifact").write_text("upstream")
    git("add", "-f", "artifact")
    git("commit", "-m", "track artifact")
    again = start(tmp_path, spec)
    again.communicate(timeout=10)
    assert local.read_text() == "local work"


def test_service_can_write_after_runner_closes_output(tmp_path):
    from dot_bridge import compute_spec_guest as guest

    script = tmp_path / "parent.py"
    script.write_text(
        Path(guest.__file__).read_text()
        + """
with job_output(str) as fd:
    subprocess.Popen([sys.executable, "-c", 'import time; from pathlib import Path; time.sleep(2); print("after runner", flush=True); Path("success").touch()'], stdout=fd, stderr=fd, start_new_session=True)
""".replace("with job_output", "import sys\nwith job_output")
    )
    subprocess.run(
        [sys.executable, script],
        cwd=tmp_path,
        env=dict(os.environ, DOT_BRIDGE_JOB_DIR=str(tmp_path)),
        stdout=subprocess.DEVNULL,
        check=True,
    )
    # Another process carries the line into the log, so it can come after the end of the service.
    log, success = tmp_path / "service-output.log", tmp_path / "success"
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline and not (success.exists() and log.exists() and "after runner" in log.read_text()):
        time.sleep(0.05)
    assert "after runner" in log.read_text()
    assert success.exists()
