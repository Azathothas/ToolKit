"""What a login file of the user prints is not the output of a command, and refuses no lease."""

import os
import shutil
import subprocess
from types import SimpleNamespace

import pytest
from test_compute_draft import HANDLE, lease  # noqa: F401

from dot_bridge import compute_admission as admission
from dot_bridge import compute_guest as guest
from dot_bridge import compute_session as session
from dot_bridge.guest_kit import guest_up

NOISE = b"Welcome back!\nagent\n"


def noisy_shell(argv, **kwargs):
    """sshd runs the last word in the user's shell, whose .bashrc prints first."""
    done = subprocess.run(["sh", "-c", argv[-1]], capture_output=True, input=kwargs.get("input"), timeout=20)
    return subprocess.CompletedProcess(argv, done.returncode, NOISE + done.stdout, done.stderr)


@pytest.mark.skipif(not shutil.which("sh"), reason="POSIX shell")
def test_output_of_a_login_file_is_not_the_output_of_a_command(monkeypatch):
    run = subprocess.run
    monkeypatch.setattr(session, "ssh_invocation", lambda *a, **k: (["ssh", "host", session.shlex.join(a[4])], None))
    monkeypatch.setattr(
        session.subprocess, "run", lambda argv, **k: noisy_shell(argv, **k) if argv[0] == "ssh" else run(argv, **k)
    )
    result = session.ssh(None, HANDLE, {}, "portal", ["printf", "%s", "a nonce"], capture_output=True)
    assert (result.returncode, result.stdout) == (0, b"a nonce")
    assert admission.remote(None, HANDLE, {}, "portal", ["sh", "-c", "echo '{}'"]) == "{}"
    failed = session.ssh(None, HANDLE, {}, "portal", ["sh", "-c", "exit 7"], capture_output=True)
    assert (failed.returncode, failed.stdout) == (7, b"")
    data = os.urandom(5000)
    assert session.ssh(None, HANDLE, {}, "portal", ["cat"], capture_output=True, input=data).stdout == data


@pytest.mark.skipif(not shutil.which("sh"), reason="POSIX shell")
def test_the_kit_and_the_container_read_past_a_login_file_too(monkeypatch, tmp_path):
    monkeypatch.setattr(guest_up, "LEASE", tmp_path)

    def run_in_guest(*argv, **kwargs):
        done = noisy_shell([" ".join(argv[argv.index("root@127.0.0.1") + 1 :])])
        return subprocess.CompletedProcess(argv, done.returncode, done.stdout.decode(), "")

    monkeypatch.setattr(guest_up, "run", run_in_guest)
    assert guest_up.ssh("echo machine-id", capture_output=True, text=True).stdout == "machine-id\n"

    def execute(environment, argv, **kwargs):
        mark, command = argv[6], argv[7:]
        done = noisy_shell([f"echo {mark}; {session.shlex.join(command)}"])
        return {"exit_code": done.returncode, "stdout": done.stdout.decode()}

    manager = SimpleNamespace(service=SimpleNamespace(execute=execute))
    monkeypatch.setattr(guest, "local", lambda *a: None)
    monkeypatch.setattr(guest.compute_keys, "fingerprint", lambda key: key)
    row = {"environment_id": "e", "compute": {"generation": HANDLE, "uml_identity": {"host_key": "k"}}}
    assert guest.direct(manager, row, ["echo", "{}"]) == {"exit_code": 0, "stdout": "{}\n"}
    assert "sys.argv[3]" in guest.DIRECT and "sys.argv[4:]" in guest.DIRECT
